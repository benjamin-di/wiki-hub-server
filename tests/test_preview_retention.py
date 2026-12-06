"""Disposable preview/converter storage must not outlive confirmed wiki purge."""

import asyncio
import base64
import os
import shutil
import subprocess
import sys
import threading
from email.message import EmailMessage
from pathlib import Path

import pytest
from test_trash import backend as backend
from test_worktree_ownership import ledger

from wiki_hub import extraction, lifecycle
from wiki_hub.service import Denied, Service, merge_text


def encoded(data=b"Synthetic private preview"):
    return base64.b64encode(data).decode()


@pytest.mark.parametrize("cancel", [False, True])
async def test_purge_drains_preview_and_repeated_cancellation(backend, monkeypatch, cancel):
    s = backend
    await s.create("owner", "target", "Target")
    entered, release = threading.Event(), threading.Event()
    paths = []

    def blocked(path, **_kwargs):
        paths.append(path)
        assert path.read_bytes() == b"Synthetic private preview"
        assert any(row["wiki"] == "target" and row["name"] == path.parent.name for row in ledger(s.git))
        entered.set()
        assert release.wait(20)
        return "Preview"

    monkeypatch.setattr("wiki_hub.extraction.extract_text", blocked)
    preview = asyncio.create_task(s.extract_preview("owner", "target", "preview.txt", encoded()))
    purge = None
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        await s.trash("owner", "target")
        purge = asyncio.create_task(s.purge("owner", "target", "target"))
        if cancel:
            preview.cancel()
            await asyncio.sleep(0)
            preview.cancel()
        await asyncio.sleep(.05)
        assert not purge.done()
        assert paths[0].read_bytes()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError if cancel else Denied):
            await preview
        if purge:
            assert (await purge)["status"] == "purged"
    assert not paths[0].exists() and ledger(s.git) == []


async def test_preview_rechecks_permission_after_waiting_for_workspace_fence(backend, monkeypatch):
    s = backend
    await s.create("owner", "target", "Target")
    await s.share("owner", "target", "reader", "contribute")
    monkeypatch.setattr("wiki_hub.extraction.extract_text", lambda _: pytest.fail("Unauthorized extraction"))
    async with s.write_lock("target"):
        task = asyncio.create_task(s.extract_preview("reader", "target", "note.txt", encoded()))
        await asyncio.sleep(0)
        s.state.set_grant("target", "reader", "none")
    with pytest.raises(Denied):
        await task
    assert not ledger(s.git)


async def test_failed_preview_cleanup_stays_owned_until_targeted_purge(backend, monkeypatch):
    s = backend
    await s.create("owner", "target", "Target")
    await s.create("owner", "neighbor", "Neighbor")
    with s.git.managed_workspace("neighbor", "preview") as neighbor:
        (neighbor / "keep.txt").write_text("Neighbor")
        remove = lifecycle.safe_remove
        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "safe_remove", lambda *args: (_ for _ in ()).throw(OSError("Removal failed")))
            with pytest.raises(OSError, match="Removal failed"):
                await s.extract_preview("owner", "target", "note.txt", encoded())
        [row] = [row for row in ledger(s.git) if row["wiki"] == "target"]
        retained = Path(row["root"]) / row["name"]
        assert (retained / "note.txt").read_bytes()
        assert lifecycle.safe_remove == remove
        await s.trash("owner", "target")
        assert (await s.purge("owner", "target", "target"))["status"] == "purged"
        assert not retained.exists() and (neighbor / "keep.txt").read_text() == "Neighbor"
    assert not ledger(s.git)


async def test_killed_preview_is_found_after_restart_without_global_sweep(backend, tmp_path):
    s = backend
    await s.create("owner", "target", "Target")
    marker = tmp_path / "location"
    child_code = '''
import asyncio, base64, sys, threading
from pathlib import Path
from conftest import LocalForgejo
from wiki_hub.config import Settings
from wiki_hub.service import Service
import wiki_hub.extraction as module

def blocked(path, **_kwargs):
    (path.parent / 'nested').mkdir()
    (path.parent / 'nested' / 'derived.txt').write_text('Synthetic derived data')
    Path(sys.argv[4]).write_text(str(path))
    threading.Event().wait(30)
    return 'Preview'

module.extract_text = blocked
settings = Settings(state_dir=Path(sys.argv[1]), workspace_dir=Path(sys.argv[2]), owner_subject='owner')
from wiki_hub.extraction_bundle import extract_bundle
s = Service(settings, LocalForgejo(Path(sys.argv[3])), extractor=extract_bundle)
asyncio.run(s.extract_preview('owner', 'target', 'preview.txt', base64.b64encode(b'Original').decode()))
'''
    child = subprocess.Popen(
        [sys.executable, "-c", child_code, str(s.settings.state_dir), str(s.settings.workspace_dir),
         str(s.forgejo.directory), str(marker)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, stderr=subprocess.PIPE)
    original = None
    try:
        async with asyncio.timeout(15):
            while not marker.exists():
                if child.poll() is not None:
                    pytest.fail(child.stderr.read().decode())
                await asyncio.sleep(.01)
        original = Path(marker.read_text())
        child.kill()
        await asyncio.to_thread(child.wait, 5)
        assert original.read_bytes() == b"Original"
        restarted = Service(s.settings, s.forgejo)
        await restarted.reconcile_archive_seals()
        await restarted.trash("owner", "target")
        assert (await restarted.purge("owner", "target", "target"))["status"] == "purged"
        assert not original.parent.exists()
        assert not ledger(restarted.git)
    finally:
        if child.poll() is None:
            child.kill()
        await asyncio.to_thread(child.wait, 5)
        child.stderr.close()
        if original is not None and original.parent.exists():
            shutil.rmtree(original.parent)


def test_nested_converters_and_tool_scratch_stay_beneath_source_owner(tmp_path, monkeypatch):
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(b"%PDF-1.4\nSynthetic", maintype="application", subtype="pdf", filename="a.pdf")
    source = tmp_path / "source.eml"
    source.write_bytes(message.as_bytes())
    scratch = []

    def run(args, **kwargs):
        root = Path(kwargs["env"]["TMPDIR"])
        assert kwargs["env"]["TEMP"] == kwargs["env"]["TMP"] == str(root)
        assert root.is_relative_to(tmp_path) and root.is_dir()
        scratch.append(root)
        (root / "tool-private.txt").write_text("Synthetic tool scratch")
        inputs = [Path(arg) for arg in args[1:] if str(arg).endswith((".pdf", ".png"))]
        assert inputs and all(path.is_relative_to(tmp_path) for path in inputs)
        output = (b"OCR text\f" if inputs[0].name == "searchable.pdf" else b"\f") if args[0] == "pdftotext" else b""
        if args[0] == "tesseract":
            assert kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
            output = b"OCR text"
        if args[0] == "pdfinfo":
            output = b"Page    1 size: 612 x 792 pts\n"
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(extraction.subprocess, "run", run)
    assert "OCR text" in extraction.extract_text(source)
    assert scratch and not any(root.exists() for root in scratch)
    assert list(tmp_path.iterdir()) == [source]


def test_format_conversion_and_drive_merge_use_owned_scratch(tmp_path, monkeypatch):
    source = tmp_path / "misnamed.bin"
    source.write_bytes(b"%PDF-1.4\nSynthetic")
    seen = []

    def dispatch(path, *args):
        assert path.parent.parent == tmp_path
        seen.append(path)
        return "Converted"

    monkeypatch.setattr(extraction, "dispatch", dispatch)
    assert extraction.extract_text(source) == "Converted"
    assert not seen[0].exists()
    assert merge_text(b"same\n", b"same\n", b"changed\n", tmp_path) == b"changed\n"
    assert list(tmp_path.iterdir()) == [source]
