"""Reproductions of the independently reviewed deletion boundaries."""

import asyncio
from dataclasses import replace

import httpx
import pytest
from test_trash import backend as backend

from wiki_hub.drive import Drive, DriveError
from wiki_hub.forgejo import Forgejo, ForgejoError
from wiki_hub.service import Service


@pytest.mark.parametrize("previous", ["ready", "trashed"])
@pytest.mark.parametrize("disabled", ["server", "root"])
async def test_disabled_drive_cannot_claim_sealing_or_purge_with_retained_storage(
        backend, tmp_path, previous, disabled):
    backend.settings = replace(backend.settings, drive_dir=tmp_path / "drive",
                               drive_control_dir=tmp_path / "control", drive_server="files.example.test")
    backend.drive = Drive(backend.settings, backend.git)
    backend.drive.prepare()
    backend.state.add_drive_device("computer", "owner", "Computer")
    await backend.create("owner", "handbook", "Handbook")
    await asyncio.gather(*backend.tasks)
    await backend.refresh_drive("handbook")
    shared = backend.drive.shared / "handbook/wiki/index.md"
    before = shared.read_bytes()
    if previous == "trashed":
        await backend.trash("owner", "handbook")
    settings = replace(backend.settings, **({"drive_server": ""} if disabled == "server" else {"drive_dir": None}))
    restarted = Service(settings, backend.forgejo)
    assert not restarted.drive.enabled
    with pytest.raises(DriveError, match="disabled while retained storage exists"):
        if previous == "ready":
            await restarted.trash("owner", "handbook")
        else:
            await restarted.purge("owner", "handbook", "handbook")
    assert restarted.state.wiki("handbook")["status"] == previous
    assert restarted.state.purge_tombstone("handbook") is None
    assert shared.read_bytes() == before
    if previous == "trashed":
        # Startup must hold readiness instead of overlooking the same storage.
        with pytest.raises(DriveError, match="disabled while retained storage exists"):
            await restarted.reconcile_archive_seals()


@pytest.mark.parametrize("id_status", [200, 403, 503])
async def test_named_repository_absence_never_finalizes_purge_when_id_is_unresolved(backend, monkeypatch, id_status):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    paths = []

    def handle(request):
        assert request.method == "GET"
        paths.append(request.url.path)
        if request.url.path == "/api/v1/repos/storage/handbook":
            return httpx.Response(404)
        assert request.url.path == "/api/v1/repositories/1"
        return httpx.Response(id_status, json={"id": 1, "name": "moved", "owner": {"login": "elsewhere"}})

    remote = Forgejo(backend.settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                                   transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(backend.forgejo, "delete_repository", remote.delete_repository)
    with pytest.raises(ForgejoError, match="recorded repository ID"):
        await backend.purge("owner", "handbook", "handbook")
    assert paths == ["/api/v1/repos/storage/handbook", "/api/v1/repositories/1"]
    assert backend.state.wiki("handbook")["status"] == "purging"
    assert backend.state.purge_tombstone("handbook") is None
    assert backend.git.repo("handbook").exists()
