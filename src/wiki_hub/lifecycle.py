"""Durable Trash transitions; no model execution and no implicit name-policy migration."""

import array
import asyncio
import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import stat
import struct
import sys
from datetime import UTC, datetime
from pathlib import Path

from .drive import VIEW_GROUP, DriveError, blob_oid, open_beneath
from .gitstore import ContentError, validate_slug

log = logging.getLogger(__name__)
TRASH_STATES = {"trashing", "trashed", "restoring", "purging"}
_FS_IOC_GETVERSION = (2 << 30) | (struct.calcsize("L") << 16) | (ord("v") << 8) | 1
_AT_SYMLINK_NOFOLLOW = 0x100
_AT_EMPTY_PATH = 0x1000
_STATX_BTIME = 0x800
_STATX_BUF_SIZE = 512  # Kernel struct statx is 256 bytes; allocate extra headroom.
_STATX_BTIME_OFFSET = 80  # offsetof(struct statx, stx_btime): int64 tv_sec + uint32 tv_nsec.

try:
    _LIBC_STATX = ctypes.CDLL("libc.so.6", use_errno=True).statx if sys.platform.startswith("linux") else None
    if _LIBC_STATX is not None:
        _LIBC_STATX.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
        _LIBC_STATX.restype = ctypes.c_int
except (AttributeError, OSError):
    _LIBC_STATX = None


def _entry_birthtime_ns(dir_fd, name):
    """Return kernel-immutable inode birth time in nanoseconds via Linux statx, else None."""
    if _LIBC_STATX is None:
        return None
    buf = ctypes.create_string_buffer(_STATX_BUF_SIZE)
    flags = _AT_EMPTY_PATH if name == "" else _AT_SYMLINK_NOFOLLOW
    ctypes.set_errno(0)
    if _LIBC_STATX(dir_fd, os.fsencode(name), flags, _STATX_BTIME, buf) != 0:
        err = ctypes.get_errno()
        if err not in (
            0,
            errno.ENOSYS,
            errno.EOPNOTSUPP,
            errno.ENOTSUP,
            errno.EINVAL,
            errno.EPERM,
            errno.ENOENT,
            errno.ENOTDIR,
            errno.ELOOP,
        ):
            raise OSError(err, os.strerror(err))
        return None
    (mask,) = struct.unpack_from("=I", buf, 0)
    if not (mask & _STATX_BTIME):
        return None
    tv_sec, tv_nsec = struct.unpack_from("=qI", buf, _STATX_BTIME_OFFSET)
    return tv_sec * 1_000_000_000 + tv_nsec


def _fd_birthtime_ns(fd):
    """Return kernel-immutable inode birth time in nanoseconds for an open fd, else None."""
    return _entry_birthtime_ns(fd, "")


def _dir_generation(dir_fd):
    """Return the filesystem's inode generation counter when supported (e.g. ext4), else None."""
    try:
        import fcntl
    except ImportError:
        return None
    buf = array.array("L", [0])
    try:
        fcntl.ioctl(dir_fd, _FS_IOC_GETVERSION, buf, True)
        return int(buf[0]) & 0xFFFFFFFF
    except OSError as exc:
        if exc.errno not in (
            errno.ENOTTY,
            errno.EOPNOTSUPP,
            errno.ENOTSUP,
            errno.EINVAL,
            errno.ENOSYS,
            errno.EPERM,
        ):
            raise
        return None


def _dir_identity(dir_fd):
    """Return ``(st_dev, st_ino, fs_gen)`` directly from an already-open directory descriptor."""
    info = os.fstat(dir_fd)
    return (info.st_dev, info.st_ino, _dir_generation(dir_fd))


def _identity_matches(actual_id, expected_id):
    """Compare directory identities, requiring matching inode generation for 3-tuple bindings."""
    if actual_id[:2] != expected_id[:2]:
        return False
    if len(expected_id) >= 3:
        return len(actual_id) >= 3 and actual_id[2] == expected_id[2]
    return True


class Denied(Exception):
    pass


def _directory(path):
    """Open every ancestor without following symlinks, including configured roots."""
    path = Path(path).absolute()
    descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_writable_dir(parent_fd, entry, *, require_id=None):
    """Open directory ``entry`` under ``parent_fd`` without following symlinks and ensure owner-rwx.

    Repairs unreadable mode-000 directories on Linux via ``O_PATH`` + ``/proc/self/fd``
    without following symlinks. Verifies ``(st_dev, st_ino) == require_id`` before
    modifying permissions when ``require_id`` is given.
    """
    path_fd = None
    repaired_from = None
    chmod_applied = False
    try:
        try:
            dir_fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except PermissionError:
            o_path = getattr(os, "O_PATH", None)
            if o_path is None:
                raise
            path_fd = os.open(entry, o_path | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            info = os.fstat(path_fd)
            if require_id is not None and (info.st_dev, info.st_ino) != require_id[:2]:
                raise ContentError("Working copy identity changed; inspect before cleanup.") from None
            repaired_from = stat.S_IMODE(info.st_mode)
            os.chmod(f"/proc/self/fd/{path_fd}", repaired_from | 0o700)
            chmod_applied = True
            # Reopen the exact directory pinned by path_fd (never re-resolving entry by name)
            # so a concurrent replacement can neither be opened nor chmod'd on rollback.
            dir_fd = os.open(f"/proc/self/fd/{path_fd}", os.O_RDONLY | os.O_DIRECTORY)
        try:
            opened = os.fstat(dir_fd)
            if require_id is not None and not _identity_matches(_dir_identity(dir_fd), require_id):
                raise ContentError("Working copy identity changed; inspect before cleanup.")
            if (opened.st_mode & 0o700) != 0o700:
                os.fchmod(dir_fd, stat.S_IMODE(opened.st_mode) | 0o700)
            chmod_applied = False
            return dir_fd
        except BaseException:
            if repaired_from is not None:
                try:
                    os.fchmod(dir_fd, repaired_from)
                    chmod_applied = False
                except OSError:
                    pass
            os.close(dir_fd)
            raise
    except BaseException:
        if chmod_applied and path_fd is not None and repaired_from is not None:
            try:
                os.chmod(f"/proc/self/fd/{path_fd}", repaired_from)
            except OSError:
                pass
        raise
    finally:
        if path_fd is not None:
            os.close(path_fd)


def _remove_subtree_at(
    parent_fd,
    name,
    *,
    expected_id=None,
    require_dir=False,
    require_empty=False,
    require_present=False,
    on_empty=None,
    verify_fd=None,
    deferred_markers=(),
):
    """Iteratively remove ``name`` under ``parent_fd`` using O(1) open fds and O_NOFOLLOW.

    Never constructs paths longer than one filename component, so trees deeper than
    Python's recursion limit or longer than ``PATH_MAX`` (4,096 bytes) remove cleanly.
    Symlink leaves are unlinked without traversal.
    """
    markers = frozenset(deferred_markers)
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if require_present:
            raise ContentError("Working copy moved or missing before cleanup; inspect before purging.") from None
        return
    if expected_id is not None and (info.st_dev, info.st_ino) != expected_id[:2]:
        raise ContentError("Working copy identity changed; inspect before cleanup.")
    if not stat.S_ISDIR(info.st_mode):
        if require_dir or require_empty:
            raise ContentError("Working copy identity changed; inspect before cleanup.")
        os.unlink(name, dir_fd=parent_fd)
        return
    orig_mode = stat.S_IMODE(info.st_mode)
    root_fd = _open_writable_dir(parent_fd, name, require_id=expected_id)
    try:
        if verify_fd is not None:
            try:
                verify_fd(root_fd)
            except BaseException:
                if (orig_mode & 0o700) != 0o700:
                    try:
                        os.fchmod(root_fd, orig_mode)
                    except OSError:
                        pass
                raise
        if require_empty:
            # Never enter the recursive deletion loop for an EMPTY_ONLY retry:
            # confirm the directory is empty (or holds only a regular deferred marker
            # file left by a crash right after on_empty() committed EMPTY_ONLY),
            # re-verify identity while root_fd is open, unlink any remaining marker,
            # and let the kernel atomically reject rmdir (ENOTEMPTY) on any new file.
            try:
                entries = os.listdir(root_fd)
                if any(entry not in markers for entry in entries):
                    raise ContentError("Working copy identity changed; inspect before cleanup.")
                for entry in entries:
                    try:
                        entry_info = os.stat(entry, dir_fd=root_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(entry_info.st_mode):
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
                if expected_id is not None:
                    try:
                        cur_info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        if require_present:
                            raise ContentError(
                                "Working copy moved or missing before cleanup; inspect before purging."
                            ) from None
                        return
                    if (cur_info.st_dev, cur_info.st_ino) != expected_id[:2]:
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
            except BaseException:
                if (orig_mode & 0o700) != 0o700:
                    try:
                        os.fchmod(root_fd, orig_mode)
                    except OSError:
                        pass
                raise
            for entry in entries:
                try:
                    os.unlink(entry, dir_fd=root_fd)
                except FileNotFoundError:
                    pass
            os.rmdir(name, dir_fd=parent_fd)
            return
        stack = [((), False)]
        while stack:
            rel, expanded = stack.pop()
            if not rel:
                if expanded:
                    # Leave top-level deferred marker files (.git / .wiki-hub-workspace)
                    # intact until on_empty() commits EMPTY_ONLY so a transient SQLite
                    # failure leaves full ownership proof on disk for retry.
                    break
                stack.append(((), True))
                for entry in os.listdir(root_fd):
                    try:
                        sub_info = os.stat(entry, dir_fd=root_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if entry in markers and stat.S_ISREG(sub_info.st_mode):
                        continue
                    if stat.S_ISDIR(sub_info.st_mode):
                        stack.append((((entry, (sub_info.st_dev, sub_info.st_ino)),), False))
                    else:
                        try:
                            os.unlink(entry, dir_fd=root_fd)
                        except FileNotFoundError:
                            pass
                continue
            cur_fd = root_fd
            owned_cur = False
            try:
                for comp, comp_id in rel[:-1]:
                    nxt = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                    opened = os.fstat(nxt)
                    if (opened.st_dev, opened.st_ino) != comp_id:
                        os.close(nxt)
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
                    if owned_cur:
                        os.close(cur_fd)
                    cur_fd = nxt
                    owned_cur = True
                leaf, leaf_id = rel[-1]
                if expanded:
                    try:
                        leaf_info = os.stat(leaf, dir_fd=cur_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if (leaf_info.st_dev, leaf_info.st_ino) != leaf_id:
                        raise ContentError("Working copy identity changed; inspect before cleanup.")
                    try:
                        os.rmdir(leaf, dir_fd=cur_fd)
                    except FileNotFoundError:
                        pass
                else:
                    try:
                        child_fd = _open_writable_dir(cur_fd, leaf, require_id=leaf_id)
                    except FileNotFoundError:
                        continue
                    try:
                        stack.append((rel, True))
                        for entry in os.listdir(child_fd):
                            try:
                                sub_info = os.stat(entry, dir_fd=child_fd, follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            if stat.S_ISDIR(sub_info.st_mode):
                                stack.append(((*rel, (entry, (sub_info.st_dev, sub_info.st_ino))), False))
                            else:
                                try:
                                    os.unlink(entry, dir_fd=child_fd)
                                except FileNotFoundError:
                                    pass
                    finally:
                        os.close(child_fd)
            except FileNotFoundError:
                continue
            finally:
                if owned_cur:
                    os.close(cur_fd)
        # Re-verify identity while root_fd is still open (preventing inode reuse)
        # immediately before committing EMPTY_ONLY and unlinking deferred markers.
        if expected_id is not None:
            try:
                cur_info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                if require_present:
                    raise ContentError(
                        "Working copy moved or missing before cleanup; inspect before purging."
                    ) from None
                return
            if (cur_info.st_dev, cur_info.st_ino) != expected_id[:2]:
                raise ContentError("Working copy identity changed; inspect before cleanup.")
        if on_empty is not None:
            on_empty()
            # Re-verify identity after the callback while root_fd is still open so a
            # replacement arriving during the SQLite write cannot be removed by rmdir.
            if expected_id is not None:
                try:
                    cur_info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    if require_present:
                        raise ContentError(
                            "Working copy moved or missing before cleanup; inspect before purging."
                        ) from None
                    return
                if (cur_info.st_dev, cur_info.st_ino) != expected_id[:2]:
                    raise ContentError("Working copy identity changed; inspect before cleanup.")
        for marker in markers:
            try:
                sub_info = os.stat(marker, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(sub_info.st_mode):
                try:
                    os.unlink(marker, dir_fd=root_fd)
                except FileNotFoundError:
                    pass
        os.rmdir(name, dir_fd=parent_fd)
    finally:
        os.close(root_fd)


def safe_remove_verified(
    root,
    relative,
    expected_id,
    *,
    require_empty=False,
    require_present=False,
    on_empty=None,
    verify_fd=None,
    deferred_markers=(),
):
    """Like ``safe_remove``, but verifies the target directory matches ``(st_dev, st_ino[, fs_gen])``."""
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or any(part in {".", ".."} for part in parts):
        raise ContentError("Invalid purge storage path.")
    try:
        descriptor = _directory(Path(root).joinpath(*parts[:-1]))
    except FileNotFoundError:
        if require_present:
            raise ContentError("Working copy moved or missing before cleanup; inspect before purging.") from None
        return
    try:
        _remove_subtree_at(
            descriptor,
            parts[-1],
            expected_id=expected_id,
            require_dir=True,
            require_empty=require_empty,
            require_present=require_present,
            on_empty=on_empty,
            verify_fd=verify_fd,
            deferred_markers=deferred_markers,
        )
    finally:
        os.close(descriptor)


def safe_remove(root, relative):
    """Remove only named application storage using directory-relative, no-follow IO.

    Symlink leaves are unlinked, never traversed. A symlink ancestor fails closed.
    Do not use recorded source_path values or Git's worktree metadata as paths.
    """
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or any(part in {".", ".."} for part in parts):
        raise ContentError("Invalid purge storage path.")
    try:
        descriptor = _directory(Path(root).joinpath(*parts[:-1]))
    except FileNotFoundError:
        return
    try:
        _remove_subtree_at(descriptor, parts[-1])
    finally:
        os.close(descriptor)


_DEFAULT_SAFE_REMOVE = safe_remove


def safe_children(path):
    try:
        descriptor = _directory(path)
    except FileNotFoundError:
        return []
    try:
        return os.listdir(descriptor)
    finally:
        os.close(descriptor)


class Lifecycle:
    """Service mixin; mutations serialize with the existing copy/access barriers."""

    def _purge_storage_identity(self):
        """Bind cleanup to original roots without resolving unsafe symlinks.

        Directory identity also detects replacement by an empty root after a
        failed removal. Missing or moved storage needs explicit recovery, not
        an assumption that the bytes have disappeared.
        """
        def root(path):
            if path is None:
                return None
            identity = {"path": str(Path(path).absolute())}
            try:
                descriptor = _directory(path)
            except FileNotFoundError:
                return {**identity, "device": None, "inode": None}
            try:
                info = os.fstat(descriptor)
                return {**identity, "device": info.st_dev, "inode": info.st_ino}
            finally:
                os.close(descriptor)

        return {"version": 1, "state": root(self.settings.state_dir),
                "workspace": root(self.settings.workspace_dir), "drive": root(self.settings.drive_dir),
                "drive_control": root(self.settings.drive_control_dir), "drive_enabled": self.drive.enabled,
                **{name: getattr(self.settings, name) for name in
                   ("drive_server", "drive_share", "drive_domain", "drive_inbox_share")}}

    def _require_purge_storage(self, slug=None):
        for cleanup in self.state.purge_cleanups():
            if slug is None or cleanup["wiki"] == slug:
                if cleanup["storage"] != self._purge_storage_identity():
                    raise DriveError("Original purge storage configuration is missing or changed. Restore it "
                                     "before finishing cleanup; retained storage removal is not confirmed.")

    def _require_drive_storage(self, slug):
        """Disabling Drive does not prove that its previously served files are gone."""
        self._require_purge_storage(slug)
        self.drive._verify_storage_receipt()
        if self.drive.enabled:
            return

        def present(root, relative):
            path = Path(relative)
            return path.name in safe_children(Path(root) / path.parent)

        meta = self.settings.state_dir / "drive-manifests"
        retained = present(meta, slug + ".json")
        for area in ("views", "parked"):
            for group in safe_children(meta / area):
                if VIEW_GROUP.fullmatch(group):
                    retained |= present(meta / area, f"{group}/{slug}.json")
        root = self.settings.drive_dir
        if root:
            root = Path(root)
            retained |= present(root, f"shared/{slug}") or present(root, f"lfs/{slug}")
            for area in ("views", "sessions", "retained"):
                for group in safe_children(root / area):
                    if VIEW_GROUP.fullmatch(group):
                        retained |= present(root / area, f"{group}/{slug}")
                        if area == "sessions":
                            for private in (".parked", ".retained", ".unpublished"):
                                retained |= present(root / area, f"{group}/{private}/{slug}")
                            retained |= bool(safe_children(root / area / group / ".staging"))
            retained |= any(re.fullmatch(r"w[pr][0-9]+-" + re.escape(slug), name)
                            for name in safe_children(root / "parked"))
            # Staging may contain ambiguous interrupted views. Inspect it with
            # the normal Drive recovery path before claiming any deletion.
            retained |= bool(safe_children(root / "staging"))
        if retained:
            raise DriveError("Drive is disabled while retained storage exists. Re-enable Drive and finish "
                             "its recovery before deleting or restoring this wiki.")

    def _lifecycle_wiki(self, subject, slug, *, restore=False):
        self.require_active(subject)
        slug = self.resolve_wiki(slug)
        wiki = self.state.wiki(slug)
        if (subject.startswith("agent:") or not wiki
                or (wiki["owner"] != subject and (restore or subject != self.settings.owner_subject))):
            raise Denied("No access to this wiki.")
        return wiki

    @staticmethod
    def _trash_result(wiki):
        return {"wiki": wiki["slug"], "status": wiki["status"],
                "pending": wiki["status"] in {"trashing", "restoring", "purging"},
                "previous_status": wiki["previous_status"], "purge_at": wiki["purge_at"]}

    async def list_trash(self, subject):
        self.require_active(subject)
        if subject.startswith("agent:"):
            raise Denied("Trash is available only to people.")
        rows = [row for row in self.state.all_wikis() if row["status"] in TRASH_STATES
                and (row["owner"] == subject or subject == self.settings.owner_subject)]
        # The label builder uses only catalog metadata; never fetch a Git overview.
        return [{"slug": row["slug"], "short_name": row["short_name"], "name_version": row["name_version"],
                 "created": row["created"], **self._trash_result(row),
                 **self._wiki_label(subject, row, rows)} for row in rows]

    def _retained_holders(self, slug):
        """Groups (people wp<n>, hosted runtimes wr<n>) holding unpublished recovery stores.

        Includes people whose devices were revoked and runtimes that stopped.
        """
        holders = set()
        root = self.settings.state_dir / "drive-unpublished"
        for group in safe_children(root):
            if VIEW_GROUP.fullmatch(group) and safe_children(root / group / slug):
                holders.add(group)
        if self.drive.enabled:
            for group in safe_children(self.drive.retained):
                if not VIEW_GROUP.fullmatch(group):
                    continue
                root = self.drive.retained / group / slug
                if any(self._retirement_has_edits(root / entry) for entry in safe_children(root)):
                    holders.add(group)
            for group in safe_children(self.drive.hosted.views):
                if not re.fullmatch(r"wr[0-9]+", group):
                    continue
                root = self.drive.hosted.views / group
                if safe_children(root / ".unpublished" / slug) or safe_children(root / ".staging"):
                    holders.add(group)
                retired = root / ".retained" / slug
                if any(self._retirement_has_edits(retired / entry) for entry in safe_children(retired)):
                    holders.add(group)
        return holders

    @staticmethod
    def _retirement_has_edits(root):
        """Clean retired inode trees are derived copies; saved changes are evidence.

        The drive flattens retired trees so held handles cannot resolve wiki paths.
        Reconstruct names from private metadata without traversing those names.
        Incomplete or invalid retirements conservatively block deletion.
        """
        try:
            if "EPOCH.json" in safe_children(root):
                return True  # Mixed-scope originals require explicit reviewed recovery.
            if "incoming" in safe_children(root):
                return True
            with open_beneath(root, "STATE.json") as stream:
                state = json.load(stream)
            if state and state.get("mode") == "read":
                return False
            if not state or state.get("mode") != "write" or not isinstance(state.get("base"), dict):
                return True
            names, files = {}, {}
            for entry in safe_children(root / "entries"):
                with open_beneath(root, f"entries/{entry}/NAME.json") as stream:
                    names[entry] = json.load(stream)
            for entry in names:
                parts, visited, cursor = [], set(), entry
                while cursor is not None:
                    if cursor in visited or cursor not in names:
                        return True
                    visited.add(cursor)
                    node = names[cursor]
                    component = node["name"]
                    if not isinstance(component, str) or component in {".", ".."} or "/" in component:
                        return True
                    parts.append(component)
                    cursor = node["parent"]
                path = "/".join(reversed(parts))
                folder = root / "entries" / entry
                if "incoming" in safe_children(folder):
                    return True
                if path.startswith("wiki/") and "FILE" in safe_children(folder):
                    with open_beneath(folder, "FILE") as stream:
                        files[path] = blob_oid(stream.read())
            base = state["base"]
            return files != {path: oid for path, oid in base.items() if path.startswith("wiki/")}
        except (OSError, ValueError, KeyError, TypeError):
            return True

    async def _capture_drive_edits(self, slug):
        if not self.drive.enabled:
            self._check_retained(slug)
        self._require_drive_storage(slug)
        if not self.drive.enabled:
            return
        async with self.drive_lock(slug):
            def capture():
                for views in (self.drive, self.drive.hosted):
                    for number in views.view_people():
                        if slug in views.view_wikis(number):
                            views.retain(number, slug, "Recover these unpublished edits before deleting this wiki.")
                    for number, parked_slug in views.parked_views():
                        if parked_slug == slug:
                            views.settle(number, slug)
            await self._thread(capture)

    def _check_retained(self, slug):
        holders = self._retained_holders(slug)
        if not holders:
            return
        with self.state.connect() as db:
            people = {"wp" + str(row["number"]): row["subject"] for row in db.execute("SELECT * FROM drive_people")}
            people.update({"wr" + str(row["number"]): row["subject"]
                           for row in db.execute("SELECT * FROM workspace_runtimes")})
        names = []
        for group in sorted(holders, key=lambda group: (group[:2], int(group[2:]))):
            subject = people.get(group, "")
            name = self._owner_name(subject, self.state.owner_profile(subject))
            # Safe, actionable fallback, never disclose account identifiers or paths.
            kind = "Drive" if group.startswith("wp") else "Workspace"
            names.append(name if name != "another person" else f"{kind} holder {group[2:]}")
        raise ContentError("Unpublished drive edits are retained for " + ", ".join(names)
                           + ". Recover or resolve their edits before deleting this wiki.")

    async def _seal_trash(self, wiki):
        slug = wiki["slug"]
        self._require_drive_storage(slug)
        await self._project_drive(slug)
        members = {wiki["owner"], *(row["subject"] for row in self.state.grants(slug))}

        def seal():
            self.forgejo.set_archived(wiki["repo_owner"], slug, True)
            self.forgejo.revoke_repository_credentials(wiki["repo_owner"], slug, wiki["repo_id"], members)
            # Revoke even former collaborators, not just the retained grant rows.
            self.forgejo.project_repository_access(wiki["repo_owner"], slug, {})

        await self._thread(seal)
        self._require_drive_storage(slug)

    async def trash(self, subject, slug):
        requested_name = slug
        slug = self._lifecycle_wiki(subject, slug)["slug"]
        async with self.copy_lock, self.access_lock(slug):
            wiki = self._lifecycle_wiki(subject, slug)
            await self._capture_drive_edits(slug)
            self._check_retained(slug)
            self.state.begin_trash(slug)
            await self._seal_trash(wiki)
            # Withdrawing views can discover saves through a held directory handle.
            # Keep the fence pending until those edits are resolved or restored.
            self._check_retained(slug)
            self.state.lifecycle_status(slug, "trashed")
            return {**self._trash_result(self.state.wiki(slug)), "can_restore": wiki["owner"] == subject,
                    **({"requested_name": requested_name} if requested_name != slug else {})}

    async def restore(self, subject, slug):
        requested_name = slug
        slug = self._lifecycle_wiki(subject, slug, restore=True)["slug"]
        async with self.copy_lock, self.access_lock(slug):
            wiki = self._lifecycle_wiki(subject, slug, restore=True)
            if wiki["status"] not in {"trashing", "trashed", "restoring"}:
                raise ContentError("Only a wiki in Trash can be restored.")
            self._require_drive_storage(slug)
            self.state.lifecycle_status(slug, "restoring")
            # Always reseal/revoke first, including cancellation after a previous
            # unarchive. Credentials are never restored, and grants stay current.
            await self._seal_trash(wiki)
            members = {wiki["owner"], *(row["subject"] for row in self.state.grants(slug))}
            roles = {}
            for member in members:
                try:
                    self.require_active(member)
                except Denied:
                    continue
                role = "admin" if member == wiki["owner"] else self.state.role(member, slug)
                if role and self.copies_allowed(member, slug, ready=False):
                    # Agents must obtain fresh, currently authorized credentials.
                    if not member.startswith("agent:"):
                        roles[member] = role

            def project():
                self.forgejo.project_repository_access(wiki["repo_owner"], slug, roles)
                self.forgejo.set_archived(wiki["repo_owner"], slug, wiki["previous_status"] == "archived")

            await self._thread(project)
            self.require_active(subject)
            self._require_drive_storage(slug)
            self.state.restored(slug)
            await self._drive_access_changed([slug])
            return {**self._trash_result(self.state.wiki(slug)), "previous_status": wiki["previous_status"],
                    **({"requested_name": requested_name} if requested_name != slug else {})}

    async def purge(self, subject, slug, confirm):
        self.require_active(subject)
        validate_slug(slug)
        requested_name = slug
        async with self.copy_lock:
            self.require_active(subject)
            # Live names resolve before confirmation, locks and storage access.
            # A completed purge can only be retried with its canonical tombstone.
            slug = self.state.resolve_name(slug) or slug
            wiki = self.state.wiki(slug)
            if wiki is None:
                tombstone = self.state.purge_tombstone(slug)
                if (subject.startswith("agent:") or not tombstone
                        or (subject != self.settings.owner_subject
                            and hashlib.sha256(subject.encode()).hexdigest() != tombstone["owner_hash"])):
                    raise Denied("No access to this wiki.")
            else:
                self._lifecycle_wiki(subject, slug)
            if not isinstance(confirm, str) or confirm != slug:
                raise ContentError("Confirm permanent deletion with the exact canonical wiki slug.")
            if wiki is None:
                self.git.clear_purge_identities(slug)
                return {"wiki": slug, "status": "purged", "pending": False,
                        "previous_status": None, "purge_at": None}
            result = await self._purge_locked(slug, subject)
            return {**result, **({"requested_name": requested_name} if requested_name != slug else {})}

    async def _purge_locked(self, slug, subject=None):
        async with self.access_lock(slug):
            wiki = self._lifecycle_wiki(subject, slug) if subject else self.state.wiki(slug)
            if wiki["status"] not in {"trashed", "purging"} or not wiki["trash_sealed"]:
                raise ContentError("Only a fully sealed wiki in Trash can be permanently deleted.")
            self._require_drive_storage(slug)
            self._check_retained(slug)
            storage = self._purge_storage_identity()
            # Commit evidence before any removal, independently of Drive manifests.
            self.state.begin_purge_cleanup(slug, storage)
        # Fence first. Drain models, Git publications, reads and drive builds before
        # removing their storage. Cancellation keeps purging durable and retryable.
        async with (self.write_lock(slug), self.build_lock(slug), self.access_lock(slug),
                    self.lock(slug), self.index_lock(slug), self.drive_lock(slug)):
            if subject:
                self._lifecycle_wiki(subject, slug)
            self._require_drive_storage(slug)
            self._check_retained(slug)
            await self._thread(self.forgejo.delete_repository, wiki["repo_owner"], slug, wiki["repo_id"])
            await self._thread(self._purge_storage, slug)
            self._require_drive_storage(slug)
            self.state.confirm_purge_cleanup(slug, storage)
            self.state.finish_purge(slug)
            self.git.clear_purge_identities(slug)
            return {"wiki": slug, "status": "purged", "pending": False,
                    "previous_status": wiki["previous_status"], "purge_at": wiki["purge_at"]}

    def _purge_storage(self, slug):
        self._require_drive_storage(slug)
        jobs = self.state.purge_jobs(slug)
        # Inventory anonymous rollback/undo and legacy copies while canonical
        # Git ownership still exists; all workspaces must be gone first. Keep
        # purge identity sentinels until finish_purge() commits so a later storage
        # failure cannot let a retry adopt replacements at completed/absent paths.
        self.git.purge_worktrees(slug, [job["id"] for job in jobs], clear_identities=False)
        for job in jobs:
            identifier = job["id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                raise ContentError("Invalid retained job identifier; inspect before purging.")
            safe_remove(self.settings.state_dir, f"sources/{identifier}")
        for name in (f"repos/{slug}", f"originals/{slug}", f"indexes/{slug}.db",
                     f"indexes/{slug}.db-wal", f"indexes/{slug}.db-shm", f"indexes/{slug}.db-journal"):
            safe_remove(self.settings.state_dir, name)
        from .dav import purge_dav_wiki
        purge_dav_wiki(self.settings.state_dir, slug)
        root = self.settings.state_dir / "drive-unpublished"
        for group in safe_children(root):
            if VIEW_GROUP.fullmatch(group):
                safe_remove(root, f"{group}/{slug}")
        if self.drive.enabled:
            for name in (f"shared/{slug}", f"lfs/{slug}"):
                safe_remove(self.drive.root, name)
            for area in ("views", "sessions", "retained"):
                for group in safe_children(self.drive.root / area):
                    if VIEW_GROUP.fullmatch(group):
                        if area == "sessions":
                            self.drive.hosted.qualify_write(int(group[2:]))
                        safe_remove(self.drive.root, f"{area}/{group}/{slug}")
                        if area == "sessions":
                            for private in (".parked", ".retained", ".unpublished"):
                                safe_remove(self.drive.root, f"sessions/{group}/{private}/{slug}")
                            # Ambiguous interrupted stages must be recovered, never deleted as another wiki.
                            if safe_children(self.drive.root / "sessions" / group / ".staging"):
                                raise ContentError("Hosted staging needs recovery before finishing wiki cleanup.")
            for name in safe_children(self.drive.parked):
                if re.fullmatch(r"w[pr][0-9]+-" + re.escape(slug), name):
                    safe_remove(self.drive.parked, name)
            for name in safe_children(self.drive.staging):
                view = re.fullmatch(r"view-(?:wr)?[0-9]+-(.+)-[0-9a-f]{32}", name)
                candidates = set()
                if view:
                    identity = view[1]
                    candidates.add(identity)
                    for top in ("wiki", "raw", "reference", "output"):
                        if identity.endswith("-" + top):
                            candidates.add(identity[:-len(top) - 1])
                if slug in candidates:
                    # Legacy staging names have no unambiguous owner marker:
                    # view-1-notes-wiki-ID can belong to notes OR notes-wiki.
                    # A retry can finish after the other build drains; never
                    # erase a neighboring wiki's possible unpublished recovery.
                    if any(other != slug and self.state.wiki(other) for other in candidates):
                        raise ContentError("Drive staging identity is ambiguous; finish drive recovery before purging.")
                    safe_remove(self.drive.staging, name)
                elif re.fullmatch(re.escape(slug) + r"\.[0-9a-f]{32}", name):
                    safe_remove(self.drive.staging, name)
                elif re.fullmatch(r"person-(?:wr)?[0-9]+-[0-9a-f]{32}", name):
                    safe_remove(self.drive.staging, f"{name}/{slug}")
        # Keep useful recovery evidence until physical storage removal succeeds.
        # The catalog obligation still survives a failure removing these files.
        for area in ("views", "parked"):
            root = self.settings.state_dir / "drive-manifests" / area
            for group in safe_children(root):
                if VIEW_GROUP.fullmatch(group):
                    safe_remove(root, f"{group}/{slug}.json")
        safe_remove(self.settings.state_dir, f"drive-manifests/{slug}.json")

    async def maintain_trash(self):
        """Supported startup/periodic hook: retry seals/purges, never restore or run models."""
        # Unlike a transient backend failure, losing the original cleanup roots
        # must fail startup readiness even when Drive is now enabled elsewhere.
        self._require_purge_storage()
        self.drive._verify_storage_receipt()
        for row in self.state.all_wikis():
            try:
                async with self.copy_lock:
                    wiki = self.state.wiki(row["slug"])
                    if not wiki:
                        continue
                    slug = wiki["slug"]
                    if wiki["status"] == "restoring":
                        # A cancelled restore may have unarchived just before its
                        # state commit. Re-seal it; only its active owner can finish.
                        async with self.access_lock(slug):
                            await self._seal_trash(wiki)
                        continue
                    if wiki["status"] == "trashing":
                        async with self.access_lock(slug):
                            await self._seal_trash(wiki)
                            self._check_retained(slug)
                            self.state.lifecycle_status(slug, "trashed")
                            wiki = self.state.wiki(slug)
                    expired = wiki["purge_at"] and datetime.fromisoformat(wiki["purge_at"]) <= datetime.now(UTC)
                    if wiki["status"] == "purging" or (wiki["status"] == "trashed" and expired):
                        await self._purge_locked(slug)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # One failed backend must not conceal pending rows or block other wikis.
                log.warning("Trash maintenance for %s pending (%s)", row["slug"], type(exc).__name__)
        # Reconcile any worktree_identities rows left behind if clear_purge_identities()
        # failed immediately after finish_purge() committed the wiki's tombstone.
        try:
            identity_wikis = await self._thread(self.git.purged_identity_wikis)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Post-purge identity cleanup enumeration pending (%s)", type(exc).__name__)
            identity_wikis = []
        for slug in identity_wikis:
            try:
                async with self.copy_lock:
                    if self.state.wiki(slug) is None and self.state.purge_tombstone(slug) is not None:
                        await self._thread(self.git.clear_purge_identities, slug)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Post-purge identity cleanup for %s pending (%s)", slug, type(exc).__name__)

    async def trash_loop(self):
        while not self.closing:
            try:
                await self.maintain_trash()
            except asyncio.CancelledError:
                raise
            except (DriveError, OSError):
                log.warning("Trash maintenance pending: original purge storage is unavailable")
            except Exception as exc:
                log.warning("Trash maintenance failed (%s)", type(exc).__name__)
            if self.closing:
                break
            try:
                await self.reconcile_uncertain_publications()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Uncertain publication reconciliation failed (%s)", type(exc).__name__)
            if self.closing:
                break
            try:
                await self.prune_stale_workspaces()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Workspace retention cleanup failed (%s)", type(exc).__name__)
            if self.closing:
                break
            await asyncio.sleep(60)
