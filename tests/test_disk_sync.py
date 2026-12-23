"""The suite skips disk flushes, and nothing else about SQLite or files changes."""
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Flushes are skipped only on Linux")
ROOT = Path(__file__).parents[1]
PROBE = '''import os, sqlite3
import conftest
database = sqlite3.connect(":memory:")
print(database.execute("PRAGMA synchronous").fetchone()[0], os.fsync.__qualname__)
'''


@pytest.mark.parametrize("switch,expected", [(None, "0 _skip_disk_syncs.<locals>.fsync"), ("1", "2 fsync")])
def test_disk_flushes_are_skipped_unless_asked_for(switch, expected):
    environment = {key: value for key, value in os.environ.items() if key != "WIKI_TEST_DISK_SYNC"}
    if switch:
        environment["WIKI_TEST_DISK_SYNC"] = switch
    result = subprocess.run([sys.executable, "-c", PROBE], env=environment, cwd=ROOT / "tests",
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == expected


def test_a_damaged_database_still_fails_at_its_first_use(tmp_path):
    path = tmp_path / "damaged.db"
    path.write_bytes(b"not a database" * 100)
    database = sqlite3.connect(path)
    with pytest.raises(sqlite3.DatabaseError):
        database.execute("SELECT name FROM sqlite_master")
    database.close()


def test_a_connection_keeps_its_own_class_and_open_transaction(tmp_path):
    class Connection(sqlite3.Connection):
        pass

    database = sqlite3.connect(tmp_path / "own.db", factory=Connection, autocommit=False)
    assert type(database) is Connection and database.in_transaction
    database.close()


def test_a_flush_still_refuses_what_the_kernel_refuses(tmp_path):
    readable = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    named_only = os.open(tmp_path, os.O_PATH | os.O_DIRECTORY)
    with (tmp_path / "file").open("w") as file, socket.socket() as connection:
        os.fsync(file)
        os.fsync(fd=readable)
        with pytest.raises(TypeError):
            os.fsync(descriptor=readable)
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fsync(named_only)
        with pytest.raises(OSError, match="Invalid argument"):
            os.fsync(connection)
    os.close(readable)
    os.close(named_only)
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fsync(named_only)


def test_a_locked_database_is_waited_for_once_and_at_its_first_use(tmp_path):
    path = tmp_path / "locked.db"
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute("CREATE TABLE entries (name TEXT)")
    holder.execute("BEGIN EXCLUSIVE")
    started = time.monotonic()
    waiting = sqlite3.connect(path, timeout=30)
    assert time.monotonic() - started < 10
    assert waiting.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    release = threading.Timer(0.2, holder.execute, ("ROLLBACK",))
    release.start()
    assert waiting.execute("SELECT * FROM entries").fetchall() == []
    release.join()
    waiting.close()
    holder.close()
