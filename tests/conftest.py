import contextlib
import errno
import os
import sqlite3
import stat
import subprocess
import sys
from dataclasses import replace
from types import ModuleType
from urllib.parse import quote

import pytest

from wiki_hub.config import Settings
from wiki_hub.forgejo import Forgejo
from wiki_hub.service import Service

# A test's files never have to survive a power cut, but flushing them to disk was
# over a third of the suite in CI.
# WIKI_TEST_DISK_SYNC=1 keeps the real flushes.
REAL_DISK_SYNC = os.environ.get("WIKI_TEST_DISK_SYNC") == "1"


def _skip_disk_syncs() -> None:
    import fcntl

    connect = sqlite3.connect

    def connect_without_sync(*args, **kwargs):
        database = connect(*args, **kwargs)
        wait = database.execute("PRAGMA busy_timeout").fetchone()[0]
        # Never wait here: a locked or damaged database reports that at its first
        # use, exactly as before, and keeps its flushes.
        database.execute("PRAGMA busy_timeout=0").close()
        try:
            with contextlib.suppress(sqlite3.Error):
                database.execute("PRAGMA synchronous=OFF").close()
        finally:
            database.execute(f"PRAGMA busy_timeout={wait}").close()
        return database

    def fsync(fd):
        # Refuse whatever the real call refuses, so only the wait is gone.
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        mode = os.fstat(fd if isinstance(fd, int) else fd.fileno()).st_mode
        if flags & os.O_PATH:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))

    sqlite3.connect = connect_without_sync
    os.fsync = fsync


if sys.platform == "linux" and not REAL_DISK_SYNC:
    _skip_disk_syncs()


# Browser skips are permitted only in non-browser runs (WIKI_TEST_BROWSER unset).
BROWSER_SKIP_REASONS: frozenset[str] = frozenset({
    "Run make check-browser to enable Chromium",
    "Set WIKI_TEST_BROWSER=chromium to exercise the inline controls",
    "Set WIKI_TEST_BROWSER=chromium to exercise the settings editor",
    "Set WIKI_TEST_BROWSER=chromium to exercise the retirement dialog",
})

# Committed allowlist of optional-environment skips permitted in CI.
ALLOWED_SKIP_REASONS: frozenset[str] = frozenset({
    "Local Tesseract is unavailable",
    "requires local PDF/OCR tools",
    "Real PDF regression requires tesseract",
    "Real PDF regression requires pdftotext",
    "Real PDF regression requires pdfimages",
    "Real PDF regression requires pdfinfo",
    "Real PDF regression requires pdftoppm",
    "PDF regression requires pdftotext",
    "PDF regression requires pdfimages",
    "PDF regression requires pdfinfo",
    "PDF regression requires pdftoppm",
    "requires an explicitly isolated disposable Samba test container",
    "real Samba qualification is opt-in; see docs/testing-samba.md",
    "Requires native Windows Credential Manager",
    "PowerShell is required",
    "PowerShell is not installed",
    "Pinned prealias source is unavailable in this source export",
})


def allowed_skip_reasons() -> frozenset[str]:
    if os.environ.get("WIKI_TEST_BROWSER"):
        return ALLOWED_SKIP_REASONS
    return ALLOWED_SKIP_REASONS | BROWSER_SKIP_REASONS


def skip_ledger_enforced() -> bool:
    return ci_environment_active() or os.environ.get("ENFORCE_SKIP_LEDGER") == "1"


def soak_xfail_enabled() -> bool:
    return ci_environment_active() or os.environ.get("SOAK_XFAIL") == "1"


def extract_skip_reason(report: pytest.TestReport) -> str:
    longrepr = report.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) >= 3:
        reason = str(longrepr[2])
    else:
        reason = str(longrepr or "")
    return reason.removeprefix("Skipped: ").strip()


class _SkipLedgerPlugin:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.unlisted: list[tuple[str, str]] = []

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if hasattr(self.config, "workerinput"):
            return
        if not report.skipped or getattr(report, "wasxfail", False):
            return
        reason = extract_skip_reason(report)
        if reason not in allowed_skip_reasons():
            self.unlisted.append((report.nodeid, reason))

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if hasattr(self.config, "workerinput"):
            return
        if skip_ledger_enforced() and self.unlisted:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(
        self,
        terminalreporter: pytest.TerminalReporter,
        exitstatus: int,
        config: pytest.Config,
    ) -> None:
        if hasattr(self.config, "workerinput"):
            return
        if skip_ledger_enforced() and self.unlisted:
            terminalreporter.section("unlisted skips rejected (skip ledger)")
            for nodeid, reason in self.unlisted:
                terminalreporter.write_line(f"UNLISTED SKIP: {nodeid}: {reason!r}")
            terminalreporter.write_line(
                "Add a reviewed reason to ALLOWED_SKIP_REASONS in tests/conftest.py "
                "or remove the skip."
            )


def pytest_configure(config: pytest.Config) -> None:
    if not config.pluginmanager.has_plugin("skip-ledger"):
        config.pluginmanager.register(_SkipLedgerPlugin(config), name="skip-ledger")


# Schedule slowest modules first so pytest-xdist worksteal avoids a tail straggler.
_SLOW_MODULES_FIRST: dict[str, int] = {
    "test_worktree_ownership.py": 0,
    "test_drive_windows.py": 1,
    "test_workspaces.py": 2,
    "test_reference_backfill_review_r5.py": 3,
    "test_reference_backfill_review_r6.py": 4,
    "test_reference_backfill_review_r5_bigview.py": 5,
    "test_reference_backfill_review_r4_drive_starve.py": 6,
    "test_archive.py": 7,
}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    items.sort(key=lambda item: _SLOW_MODULES_FIRST.get(item.path.name, len(_SLOW_MODULES_FIRST)))
    if not soak_xfail_enabled():
        return
    soak_xfail = pytest.mark.xfail(
        strict=False,
        reason="soak: promoting after 20 consecutive passes",
    )
    for item in items:
        if item.get_closest_marker("soak") is not None:
            item.add_marker(soak_xfail)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[object]):
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and (
        report.failed or (report.skipped and hasattr(report, "wasxfail"))
    ):
        item._browser_diag_failed = True  # type: ignore[attr-defined]


try:
    from _ci_browser_diagnostics import ci_environment_active, load_browser_diagnostics
except ImportError:
    def ci_environment_active() -> bool:
        return False

    def load_browser_diagnostics() -> ModuleType | None:
        return None


@pytest.fixture(autouse=True)
def _browser_failure_diagnostics(request: pytest.FixtureRequest):
    if not os.environ.get("WIKI_TEST_BROWSER"):
        yield
        return
    diag_mod = load_browser_diagnostics()
    if diag_mod is None:
        yield
        return
    recorder = diag_mod.BrowserDiagnosticsRecorder(
        request.node.nodeid,
        full_trace_env="WIKI_BROWSER_FULL_TRACE",
        diagnostics_dir_env="WIKI_BROWSER_DIAGNOSTICS_DIR",
    )
    with diag_mod.install_playwright_hooks(recorder):
        yield
    if getattr(request.node, "_browser_diag_failed", False) and recorder.has_activity and not recorder.flushed:
        recorder.flush()
    elif not recorder.flushed:
        recorder.stop_traces_without_saving()


class LocalForgejo:
    username = staticmethod(Forgejo.username)

    def __init__(self, directory):
        self.directory = directory

    def ensure_owner(self, _subject):
        return "owner"

    def ensure_storage(self, _slug):
        return "storage"

    def transfer_storage(self, owner, target, slug, identifier):
        pass

    def revoke_repository_credentials(self, owner, slug, identifier, subjects):
        pass

    def project_repository_access(self, owner, slug, roles):
        pass

    def create_repository(self, _owner, slug):
        path = self.directory / (slug + ".git")
        if not path.exists():
            subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(path)],
                           capture_output=True, check=True)
        return {"id": 1}

    def repository_url(self, _owner, slug, public=False):
        return str(self.directory / (slug + ".git"))

    def set_collaborator(self, owner, slug, subject, role):
        pass

    def revoke_copies(self, owner, slug, subject):
        pass

    def set_archived(self, owner, slug, archived):
        pass

    def clone_credential(self, owner, slug, write=True, subject=None):
        return {"url": self.repository_url(owner, slug), "username": owner, "token": "synthetic-repo-only"}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        state_dir=tmp_path / "state", workspace_dir=tmp_path / "workspaces",
        public_url="https://wiki.example.test", oidc_issuer="https://id.example.test",
        oidc_audience="https://wiki.example.test/mcp", oidc_client_id="wiki-cli", owner_subject="owner",
        forgejo_url="https://git.example.test", forgejo_public_url="https://git.example.test",
        forgejo_username="operator", forgejo_password="synthetic-backend-password",
    )


@pytest.fixture
def service(settings, tmp_path):
    async def runner(work, _job, raw, reference):
        source = (work / reference).read_text().replace(f"Source: {raw}\n", f"Source: `{raw}`\n")
        (work / "wiki/workshop.md").write_text(
            f"# Workshop\n\nThe workshop opens at 09:30.\n\nSource: [{raw}](../{quote(raw)})\n\n"
            f"Extracted reference: [{reference}](../{reference})\n\n{source}"
        )
        (work / "wiki/index.md").write_text("# Starter\n\n[Workshop](workshop.md)\n")

    return Service(replace(settings, upload_limit=1024 * 1024), LocalForgejo(tmp_path), runner=runner)


@pytest.fixture(autouse=True)
def isolated_test_extraction(monkeypatch):
    from wiki_hub.extraction_bundle import extract_bundle
    original = Service.__init__

    def initialize(self, *args, **kwargs):
        kwargs.setdefault("extractor", extract_bundle)
        original(self, *args, **kwargs)

    monkeypatch.setattr(Service, "__init__", initialize)
