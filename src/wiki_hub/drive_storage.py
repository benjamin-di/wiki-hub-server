"""Durable ownership of Drive roots, independent of disposable projection metadata."""

import json
import os
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path

MARKER = ".wiki-hub-storage-id"


class StorageError(Exception):
    pass


UNRECORDED = ("Drive storage ownership is unrecorded; restore a trustworthy receipt and its original roots "
              "or follow the copied-state Drive recovery procedure.")
CHANGED = ("Drive storage roots changed or were replaced, or its enabled configuration changed; restore the "
           "recorded storage or follow the copied-state Drive recovery procedure.")
DISABLED = ("Drive is disabled while retained storage exists or its ownership is unresolved. Re-enable the "
            "recorded configuration and finish recovery before deleting or restoring this wiki.")


def directory(path, *, create=False):
    """Open roots through directory descriptors; never resolve a symlink ancestor."""
    path = Path(path).absolute()
    if ".." in path.parts:
        raise StorageError("Drive storage roots must not contain parent traversal.")
    descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:]:
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=descriptor)
                    os.fsync(descriptor)
                except FileExistsError:
                    pass
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


class DriveStorage:
    def __init__(self, settings):
        self.settings = settings
        self.receipt = settings.state_dir / "drive-storage-receipt.json"

    def _identity(self, path):
        if path is None:
            return None
        try:
            descriptor = directory(path)
        except FileNotFoundError as exc:
            raise StorageError(CHANGED) from exc
        try:
            info = os.fstat(descriptor)
            try:
                fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
            except FileNotFoundError as exc:
                raise StorageError(CHANGED) from exc
            with os.fdopen(fd) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise StorageError(CHANGED)
                token = stream.read(33)
                if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
                    raise StorageError(CHANGED)
            return {"path": str(Path(path).absolute()), "device": info.st_dev, "inode": info.st_ino, "id": token}
        finally:
            os.close(descriptor)

    def _configuration(self):
        return {"version": 1, "drive": self._identity(self.settings.drive_dir),
                "control": self._identity(self.settings.drive_control_dir),
                "enabled": self.settings.drive_enabled,
                **{name: getattr(self.settings, name) for name in
                   ("drive_server", "drive_share", "drive_domain", "drive_inbox_share")}}

    def _read(self):
        try:
            parent = directory(self.settings.state_dir)
        except FileNotFoundError:
            return None
        try:
            try:
                fd = os.open(self.receipt.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                return None
            with os.fdopen(fd) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise StorageError("Drive storage ownership receipt must be a regular file.")
                recorded = json.load(stream)
                if not isinstance(recorded, dict):
                    raise StorageError("Drive storage ownership receipt is invalid; recovery is required.")
                return recorded
        finally:
            os.close(parent)

    def _legacy_evidence(self):
        # A changed empty configured root says nothing about old served trees.
        # Include catalog evidence even if manifests or device accounts were removed.
        for path in (self.settings.drive_dir, self.settings.drive_control_dir,
                     self.settings.state_dir / "drive-manifests",
                     self.settings.state_dir / "drive-unpublished"):
            if path is None:
                continue
            try:
                descriptor = directory(path)
            except FileNotFoundError:
                continue
            try:
                if os.listdir(descriptor):
                    return True
            finally:
                os.close(descriptor)
        database = self.settings.state_dir / "wiki-hub.db"
        if database.is_symlink():
            raise StorageError("Drive catalog evidence must not be a symlink.")
        if database.exists():
            if not database.is_file():
                raise StorageError("Drive catalog evidence must be a regular file.")
            with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ("drive_people", "drive_devices", "drive_meta"):
                    if table in tables and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                        return True
        return False

    def verify(self):
        try:
            recorded = self._read()
            if recorded is None:
                if self.settings.drive_enabled or self._legacy_evidence():
                    raise StorageError(UNRECORDED if self.settings.drive_enabled else DISABLED)
                return
            if not self.settings.drive_enabled:
                raise StorageError(DISABLED)
            if recorded != self._configuration():
                raise StorageError(CHANGED)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise StorageError("Drive storage ownership cannot be verified; restore the recorded roots and receipt "
                               "or follow the copied-state Drive recovery procedure.") from exc

    def prepare(self):
        """Establish ownership only for a new empty installation, before exposure."""
        try:
            if self._read() is not None:
                self.verify()
                # Another initializer may have linked the receipt immediately
                # before this read. Finish its directory durability barrier too.
                parent = directory(self.settings.state_dir)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
                return
            if not self.settings.drive_enabled or self._legacy_evidence():
                raise StorageError(UNRECORDED)
            # These empty roots are private until the durable receipt is installed.
            for path in dict.fromkeys((self.settings.drive_dir, self.settings.drive_control_dir)):
                descriptor = directory(path, create=True)
                try:
                    fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=descriptor)
                    with os.fdopen(fd, "w") as stream:
                        stream.write(uuid.uuid4().hex)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            recorded = self._configuration()
            parent = directory(self.settings.state_dir, create=True)
            temporary = ".drive-storage-" + uuid.uuid4().hex
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
                with os.fdopen(fd, "w") as stream:
                    json.dump(recorded, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                installed = False
                try:
                    try:
                        os.link(temporary, self.receipt.name, src_dir_fd=parent, dst_dir_fd=parent,
                                follow_symlinks=False)
                        installed = True
                    except FileExistsError:
                        pass  # A competing initializer must have recorded the same roots.
                    os.fsync(parent)
                except BaseException:
                    # A failed directory sync must not leave a receipt that a
                    # later exposure could mistake for established ownership.
                    if installed:
                        os.unlink(self.receipt.name, dir_fd=parent)
                    raise
            finally:
                os.unlink(temporary, dir_fd=parent)
                os.close(parent)
            self.verify()
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise StorageError("Drive storage ownership could not be recorded; recovery is required.") from exc
