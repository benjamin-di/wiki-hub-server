"""Drive API endpoints and the Windows connection flow, with fake Windows tools."""
import asyncio
import os

import httpx
import pytest
from test_drive import FakeAgent, drive_service, drive_settings  # noqa: F401 - shared fixtures
from test_http_mcp import FixtureVerifier

from wiki_hub import drive_client
from wiki_hub.cli import CredentialStore
from wiki_hub.server import create_app

pytestmark = pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux ACL support is required")


class FakeWindows(drive_client.WindowsDrive):
    def __init__(self, mapped=None):
        self.mapped = dict(mapped or {})
        self.credentials = {}
        self.labels = {}
        self.calls = []

    def mappings(self):
        return dict(self.mapped)

    def free_letter(self, preferred="W:"):
        return next(f"{c}:" for c in "WZYX" if f"{c}:" not in self.mapped)

    def save_credential(self, target, username, password):
        self.credentials[target] = (username, password)

    def delete_credential(self, target):
        self.credentials.pop(target, None)

    def map(self, letter, unc):
        self.calls.append(("map", letter, unc))
        self.mapped[letter] = unc

    def unmap(self, letter):
        self.calls.append(("unmap", letter))
        self.mapped.pop(letter, None)

    def label(self, unc, text):
        self.labels[unc] = text


class AppClient:
    """The CLI client's request interface against the in-process application."""

    def __init__(self, app, token):
        self.server = "https://wiki.example.test"
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=self.server)
        self.token = token

    async def arequest(self, method, path, **kwargs):
        response = await self.http.request(method, path, headers={"Authorization": f"Bearer {self.token}"},
                                           **kwargs)
        if not response.is_success:
            raise drive_client.DriveClientError(f"Request failed (HTTP {response.status_code}).")
        return response.json()


async def run_cli(function, client, *args, **kwargs):
    """Run a synchronous CLI flow whose requests go to the async in-process app."""
    loop = asyncio.get_running_loop()

    class Bridge:
        server = client.server

        def request(self, method, path, **request_kwargs):
            return asyncio.run_coroutine_threadsafe(client.arequest(method, path, **request_kwargs), loop).result(30)

    return await asyncio.to_thread(function, Bridge(), *args, **kwargs)


@pytest.fixture
async def agent_task(drive_settings):  # noqa: F811
    fake = FakeAgent(drive_settings.drive_control_dir)
    task = asyncio.create_task(fake.run())
    yield fake
    fake.running = False
    await task


async def test_windows_connect_saves_hidden_credential_maps_and_reconnects(drive_service, drive_settings,  # noqa: F811
                                                                           agent_task, tmp_path):
    await drive_service.create("owner", "starter", "Starter")
    app = create_app(drive_settings, drive_service, FixtureVerifier())
    client = AppClient(app, "owner-token")
    store = CredentialStore(tmp_path / "cli")
    windows = FakeWindows({"L:": "\\\\192.0.2.10\\shared"})
    printed = []
    result = await run_cli(drive_client.connect, client, store, windows=windows, out=printed.append)
    assert result["letter"] == "W:"
    username, password = windows.credentials["files.example.test"]
    assert username == "wd1" and len(password) >= 40
    assert windows.mapped["W:"] == "\\\\files.example.test\\wikis" and windows.mapped["L:"].endswith("shared")
    assert windows.labels == {"\\\\files.example.test\\wikis": "Wiki",
                              "\\\\files.example.test\\inbox": "Wiki Inbox"}
    assert windows.mapped[result["inbox_letter"]] == "\\\\files.example.test\\inbox"
    assert password not in "".join(printed) and password not in (tmp_path / "cli" / "config.json").read_text()
    assert printed[-1].endswith("You can edit pages in the wiki folder of 1 wiki(s).")
    # Connecting again is idempotent while the device remains valid.
    again = await run_cli(drive_client.connect, client, store, windows=windows, out=printed.append)
    assert again["device"] == result["device"] and len(windows.calls) == 2
    # A revoked device is replaced; the old mapping is recreated with the new login.
    await drive_service.revoke_drive_device("owner", result["device"])
    replaced = await run_cli(drive_client.connect, client, store, windows=windows, out=printed.append)
    assert replaced["device"] != result["device"] and windows.credentials["files.example.test"][0] == "wd2"
    assert ("unmap", "W:") in windows.calls
    status = await run_cli(drive_client.status, client, store, windows=windows)
    assert status["letter"] == "W:" and status["this_device"] == replaced["device"]
    assert [d["id"] for d in status["devices"]] == [replaced["device"]]
    everything = await run_cli(drive_client.status, client, store, windows=windows, revoked=True)
    assert len(everything["devices"]) == 2
    gone = await run_cli(drive_client.disconnect, client, store, windows=windows, out=printed.append)
    assert gone["revoked"] is True and "W:" not in windows.mapped and windows.credentials == {}
    assert drive_service.state.drive_device(replaced["device"])["revoked"] == 1


async def test_failed_mapping_revokes_the_new_device(drive_service, drive_settings, agent_task, tmp_path):  # noqa: F811
    app = create_app(drive_settings, drive_service, FixtureVerifier())
    client = AppClient(app, "owner-token")

    class Unreachable(FakeWindows):
        def map(self, letter, unc):
            raise drive_client.DriveClientError("Windows could not map W:")

    windows = Unreachable()
    with pytest.raises(drive_client.DriveClientError):
        await run_cli(drive_client.connect, client, CredentialStore(tmp_path / "cli"), windows=windows,
                      out=lambda _text: None)
    assert [d["revoked"] for d in drive_service.state.drive_devices("owner")] == [1]
    assert windows.credentials == {}


@pytest.mark.parametrize("cleanup_failure", ["mappings", "unmap"])
@pytest.mark.parametrize("revocation_fails", [False, True])
def test_failed_connect_attempts_all_cleanup_and_preserves_original_error(tmp_path, cleanup_failure,
                                                                         revocation_fails):
    unc, inbox = "\\\\files.example.test\\wikis", "\\\\files.example.test\\inbox"
    original = drive_client.DriveClientError("Original Inbox label failure")

    class Client:
        server = "https://wiki.example.test"

        def __init__(self):
            self.revocations = []
            self.credential = {"device": {"id": "new-device"}, "unc": unc, "server": "files.example.test",
                               "share": "wikis", "login": "fixture-drive", "password": "synthetic-drive-password"}

        def request(self, method, path, **kwargs):
            if method == "GET":
                return {"devices": [{"id": "old-device", "revoked": False}], "unc": unc,
                        "inbox_unc": inbox, "wikis": []}
            if path.endswith("/revoke"):
                self.revocations.append(path)
                if revocation_fails:
                    raise RuntimeError("Server revocation unavailable")
                return {"revoked": True, "pending": True}
            assert path == "/api/drive/devices"
            return self.credential

    class CleanupFailure(FakeWindows):
        cleaning = False

        def __init__(self):
            super().__init__({"L:": "\\\\files.example.test\\unrelated"})
            self.unmap_attempts = []
            self.deleted = []
            self.created_mappings = {}

        def label(self, remote, text):
            if remote == inbox:
                self.created_mappings = {letter: value for letter, value in self.mapped.items()
                                         if value in (unc, inbox)}
                self.cleaning = True
                raise original
            super().label(remote, text)

        def mappings(self):
            if self.cleaning and cleanup_failure == "mappings":
                raise RuntimeError("Cleanup mapping enumeration failed")
            return super().mappings()

        def unmap(self, letter):
            self.unmap_attempts.append(letter)
            if self.cleaning and cleanup_failure == "unmap" and len(self.unmap_attempts) == 1:
                raise RuntimeError("Cleanup unmap failed")
            super().unmap(letter)

        def delete_credential(self, target):
            self.deleted.append(target)
            super().delete_credential(target)

    client, windows = Client(), CleanupFailure()
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    drive_client._save_record(store, client.server, {"device": "old-device", "unc": unc})
    with pytest.raises(drive_client.DriveClientError) as caught:
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert caught.value is original
    assert client.revocations == ["/api/drive/devices/new-device/revoke", "/api/drive/devices/old-device/revoke"]
    assert windows.deleted == ["files.example.test"] and windows.credentials == {}
    record = drive_client._record(store, client.server)
    assert record["cleanup_only"] and record["pending_revocations"] == ["new-device", "old-device"]
    assert "password" not in client.credential
    assert windows.mapped["L:"] == "\\\\files.example.test\\unrelated"
    if cleanup_failure == "unmap":
        assert set(windows.unmap_attempts) == set(windows.created_mappings)
        assert len(windows.created_mappings) == 2


async def test_drive_endpoints_require_people_and_hide_secrets(drive_service, drive_settings, agent_task,  # noqa: F811
                                                               service, settings):
    app = create_app(drive_settings, drive_service, FixtureVerifier())
    client = AppClient(app, "stranger-token")
    created = await client.arequest("POST", "/api/drive/devices", json={"name": "Phone"})
    assert created["login"] == "wd1" and "password" in created
    listed = await client.arequest("GET", "/api/drive/devices")
    assert "password" not in str(listed)
    with pytest.raises(drive_client.DriveClientError, match="403"):
        await client.arequest("GET", "/api/drive/devices", params={"subject": "owner"})
    owner = AppClient(app, "owner-token")
    assert (await owner.arequest("GET", "/api/drive/devices", params={"subject": "stranger"}))[0]["name"] == "Phone"
    disabled = AppClient(create_app(settings, service, FixtureVerifier()), "owner-token")
    with pytest.raises(drive_client.DriveClientError, match="400"):
        await disabled.arequest("GET", "/api/drive")


def test_windows_mapping_parser_reads_net_use_output():
    class Output(drive_client.WindowsDrive):
        def run(self, *args):
            text = ("New connections will be remembered.\n\nStatus       Local     Remote                    Network\n"
                    "-------------------------------------------------------------------------------\n"
                    "OK           W:        \\\\wiki.example.test\\wikis   Microsoft Windows Network\n"
                    "Unavailable  L:        \\\\192.0.2.10\\shared       Microsoft Windows Network\n"
                    "The command completed successfully.\n")
            return type("Result", (), {"stdout": text, "returncode": 0})()

    assert Output().mappings() == {"W:": "\\\\wiki.example.test\\wikis", "L:": "\\\\192.0.2.10\\shared"}


def test_windows_privacy_support_reads_net_use_help_from_stderr():
    calls = []

    class HelpOnStderr(drive_client.WindowsDrive):
        def run(self, *args):
            calls.append(args)
            if args == ("use", "/?"):
                return type("Result", (), {
                    "stdout": "",
                    "stderr": "NET USE ... [/REQUIREINTEGRITY] [/REQUIREPRIVACY]\n",
                    "returncode": 1,
                })()
            return type("Result", (), {"stdout": "", "stderr": "", "returncode": 0})()

    drive = HelpOnStderr()
    assert drive.supports_required_privacy() is True
    drive.map("W:", "\\\\wiki.example.test\\wikis")
    assert calls[-1] == ("use", "W:", "\\\\wiki.example.test\\wikis", "/persistent:yes",
                         "/requireprivacy", "/requireintegrity")

    class NoPrivacy(drive_client.WindowsDrive):
        def run(self, *args):
            return type("Result", (), {"stdout": "NET USE [/PERSISTENT:{YES | NO}]", "stderr": "", "returncode": 0})()

    assert NoPrivacy().supports_required_privacy() is False


def test_disconnect_retains_device_until_revocation_is_confirmed(tmp_path):
    class Client:
        server = "https://wiki.example.test"
        pending = True

        def request(self, method, path):
            assert (method, path) == ("POST", "/api/drive/devices/drive-test/revoke")
            return {"id": "drive-test", "revoked": True, "pending": self.pending}

    client, store = Client(), CredentialStore(tmp_path / "cli")
    store.keyring = None
    record = {"device": "drive-test", "unc": "\\\\files.example.test\\wikis"}
    drive_client._save_record(store, client.server, record)
    windows, printed = FakeWindows({"W:": record["unc"]}), []
    result = drive_client.disconnect(client, store, windows=windows, out=printed.append)
    assert result["pending"] and "pending" in printed[-1]
    assert windows.mapped == {}
    retained = drive_client._record(store, client.server)
    assert retained["device"] == record["device"] and retained["pending_revocations"] == [record["device"]]
    assert result["id"] == record["device"]
    client.pending = False
    assert not drive_client.disconnect(client, store, windows=windows, out=printed.append)["pending"]
    assert drive_client._record(store, client.server) is None


@pytest.mark.parametrize("observation", [None, {"age": 120, "generation": 1, "devices": {}},
                                         {"age": 0, "generation": 0, "devices": {}}])
async def test_missing_or_stale_observation_cannot_confirm_revocation(drive_service, observation):  # noqa: F811
    device = drive_service.state.add_drive_device("drive-test", "owner", "Computer")
    drive_service.state.revoke_drive_device(device["id"])
    device = drive_service.state.drive_device(device["id"])
    assert drive_service._public_device(device, observation)["pending"]
    current = {"age": 0, "generation": drive_service.state.drive_generation(), "devices": {}}
    assert not drive_service._public_device(device, current)["pending"]


class RevocationClient:
    server = "https://wiki.example.test"
    unc = "\\\\files.example.test\\wikis"

    def __init__(self, outcome="pending", *, previous=False):
        self.outcome = outcome
        self.devices = {"previous": False} if previous else {}
        self.created = []
        self.revocations = []

    def request(self, method, path, **kwargs):
        if method == "GET":
            return {"devices": [{"id": identifier, "revoked": revoked}
                                for identifier, revoked in self.devices.items()], "unc": self.unc, "wikis": []}
        if path.endswith("/revoke"):
            identifier = path.split("/")[-2]
            self.revocations.append(identifier)
            if self.outcome == "unavailable":
                raise drive_client.DriveClientError("Revocation service unavailable")
            self.devices[identifier] = True
            return {"id": identifier, "revoked": True, "pending": self.outcome == "pending"}
        assert (method, path) == ("POST", "/api/drive/devices")
        identifier = f"new-{len(self.created) + 1}"
        self.devices[identifier] = False
        credential = {"device": {"id": identifier}, "unc": self.unc, "server": "files.example.test",
                      "share": "wikis", "login": "fixture", "password": "x" * 48}
        self.created.append(credential)
        return credential


class MappingFailure(FakeWindows):
    failing = True

    def map(self, letter, unc):
        if self.failing:
            raise drive_client.DriveClientError("Original mapping failure")
        super().map(letter, unc)


@pytest.mark.parametrize("outcome", ["pending", "unavailable"])
@pytest.mark.parametrize("previous", [False, True])
def test_failed_connect_keeps_revocations_retryable(tmp_path, outcome, previous):
    client, windows = RevocationClient(outcome, previous=previous), MappingFailure()
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    if previous:
        drive_client._save_record(store, client.server, {"device": "previous", "unc": client.unc})
    with pytest.raises(drive_client.DriveClientError, match="Original mapping failure"):
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    record = drive_client._record(store, client.server)
    assert record is not None
    assert set(record["pending_revocations"]) == ({"new-1", "previous"} if previous else {"new-1"})
    assert "password" not in client.created[0]
    assert windows.credentials == {}
    # A separate CLI invocation can finish every unconfirmed revocation.
    client.outcome = "confirmed"
    reopened = CredentialStore(tmp_path / "cli")
    reopened.keyring = None
    result = drive_client.disconnect(client, reopened, windows=windows, out=lambda _text: None)
    assert not result["pending"]
    assert drive_client._record(reopened, client.server) is None
    assert set(client.revocations) == ({"new-1", "previous"} if previous else {"new-1"})


@pytest.mark.parametrize("outcome", ["pending", "unavailable"])
def test_connect_finishes_pending_cleanup_before_issuing_another_device(tmp_path, outcome):
    client, windows = RevocationClient(outcome), MappingFailure()
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    with pytest.raises(drive_client.DriveClientError, match="Original mapping failure"):
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    with pytest.raises(drive_client.DriveClientError, match="[Rr]evocation"):
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert len(client.created) == 1
    client.outcome, windows.failing = "confirmed", False
    result = drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert result["device"] == "new-2" and len(client.created) == 2
    assert client.devices == {"new-1": True, "new-2": False}


@pytest.mark.parametrize("outcome", ["pending", "unavailable"])
def test_connected_replacement_remembers_unconfirmed_previous_revocation(tmp_path, outcome):
    client, windows = RevocationClient(outcome, previous=True), FakeWindows()
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    drive_client._save_record(store, client.server, {"device": "previous", "unc": client.unc})
    try:
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    except drive_client.DriveClientError:
        pass  # An unavailable server may report the pending replacement cleanup.
    record = drive_client._record(store, client.server)
    assert record["device"] == "new-1" and record.get("pending_revocations") == ["previous"]
    client.outcome = "confirmed"
    result = drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert result["device"] == "new-1" and len(client.created) == 1
    assert client.devices == {"previous": True, "new-1": False}
    assert not drive_client._record(store, client.server).get("pending_revocations")


def test_connection_record_write_failure_cleans_up_device_and_login(tmp_path, monkeypatch):
    client, windows = RevocationClient("confirmed"), FakeWindows()
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    original = OSError("Synthetic settings write failure")
    save = drive_client._save_record

    def fail_connection_record(*args):
        if args[-1] and not args[-1].get("cleanup_only"):
            raise original
        save(*args)

    monkeypatch.setattr(drive_client, "_save_record", fail_connection_record)
    with pytest.raises(OSError) as caught:
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert caught.value is original
    assert client.devices == {"new-1": True}
    assert windows.credentials == {} and windows.mapped == {}
    assert "password" not in client.created[0]


def test_disconnect_attempts_revocation_after_local_cleanup_failure(tmp_path):
    client = RevocationClient("confirmed", previous=True)
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    drive_client._save_record(store, client.server, {"device": "previous", "unc": client.unc})

    class UnmapFailure(FakeWindows):
        def unmap(self, letter):
            raise drive_client.DriveClientError("Synthetic unmap failure")

    windows = UnmapFailure({"W:": client.unc})
    with pytest.raises(drive_client.DriveClientError, match="Synthetic unmap failure"):
        drive_client.disconnect(client, store, windows=windows, out=lambda _text: None)
    assert client.devices["previous"]
    assert drive_client._record(store, client.server) is not None
    drive_client.disconnect(client, store, windows=FakeWindows(), out=lambda _text: None)
    assert drive_client._record(store, client.server) is None


def test_credential_save_failure_preserves_previous_connection_and_cleanup(tmp_path):
    client = RevocationClient("unavailable", previous=True)
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None
    drive_client._save_record(store, client.server, {"device": "previous", "unc": client.unc})

    class SaveFailure(FakeWindows):
        def save_credential(self, *args):
            raise drive_client.DriveClientError("Credential write refused")

    windows = SaveFailure({"L:": r"\\files.example.test\unrelated"})
    windows.credentials["files.example.test"] = ("previous", "x" * 48)
    with pytest.raises(drive_client.DriveClientError, match="Credential write refused"):
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    record = drive_client._record(store, client.server)
    assert record["device"] == "previous" and not record.get("cleanup_only")
    assert record["pending_revocations"] == ["new-1"]
    assert client.revocations == ["new-1"] and not client.devices["previous"]
    assert windows.credentials["files.example.test"][0] == "previous"
    client.outcome = "confirmed"
    # Resuming the failed new-device cleanup must not revoke the healthy previous login.
    windows = FakeWindows({"W:": client.unc})
    result = drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert result["device"] == "previous" and len(client.created) == 1
    assert not client.devices["previous"] and client.devices["new-1"]


def test_original_connect_error_survives_closed_output(tmp_path):
    client, windows = RevocationClient("unavailable"), MappingFailure()
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None

    def closed_output(_text):
        raise BrokenPipeError("Output closed")

    with pytest.raises(drive_client.DriveClientError, match="Original mapping failure"):
        drive_client.connect(client, store, windows=windows, out=closed_output)
    record = drive_client._record(store, client.server)
    assert record["pending_revocations"] == ["new-1"]
    observed = drive_client.status(client, store, windows=windows)
    assert observed["this_device"] is None and observed["pending_revocations"] == ["new-1"]
    assert "x" * 48 not in (tmp_path / "cli" / "config.json").read_text()
    assert "password" not in client.created[0]


def test_non_windows_failed_password_output_revokes_device(tmp_path, monkeypatch):
    monkeypatch.setattr(drive_client, "WINDOWS", False)
    client = RevocationClient("pending")
    store = CredentialStore(tmp_path / "cli")
    store.keyring = None

    def closed_output(_text):
        raise BrokenPipeError("Output closed")

    with pytest.raises(BrokenPipeError, match="Output closed"):
        drive_client.connect(client, store, out=closed_output)
    assert drive_client._record(store, client.server)["pending_revocations"] == ["new-1"]
    assert "password" not in client.created[0]
    client.outcome = "confirmed"
    assert not drive_client.disconnect(client, store, out=lambda _text: None)["pending"]


@pytest.mark.parametrize("failed_operation", ["mappings", "unmap", "delete_credential"])
def test_connect_resumes_failed_local_cleanup_before_new_device(tmp_path, failed_operation):
    client, store = RevocationClient("confirmed"), CredentialStore(tmp_path / "cli")
    store.keyring = None

    class CleanupFailure(MappingFailure):
        cleaning = False
        fail_cleanup = True

        def map(self, *args):
            self.cleaning = True
            super().map(*args)

        def mappings(self):
            if self.cleaning and self.fail_cleanup and failed_operation == "mappings":
                raise drive_client.DriveClientError("Cleanup list failure")
            return super().mappings()

        def unmap(self, *args):
            if self.fail_cleanup and failed_operation == "unmap":
                raise drive_client.DriveClientError("Cleanup unmap failure")
            super().unmap(*args)

        def delete_credential(self, *args):
            if self.fail_cleanup and failed_operation == "delete_credential":
                raise drive_client.DriveClientError("Cleanup credential failure")
            super().delete_credential(*args)

    windows = CleanupFailure({"W:": client.unc, "L:": r"\\files.example.test\unrelated"})
    with pytest.raises(drive_client.DriveClientError):
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert drive_client._record(store, client.server)["cleanup_only"]
    with pytest.raises(drive_client.DriveClientError, match="Cleanup"):
        drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert len(client.created) == 1
    windows.fail_cleanup, windows.failing = False, False
    result = drive_client.connect(client, store, windows=windows, out=lambda _text: None)
    assert result["device"] == "new-2" and windows.mapped["L:"].endswith("unrelated")


@pytest.mark.parametrize("operation", ["mappings", "unmap"])
def test_native_windows_network_cleanup_checks_exit_status(operation):
    class FailedCommand(drive_client.WindowsDrive):
        def run(self, *args):
            return type("Result", (), {"stdout": "", "returncode": 2})()

    with pytest.raises(drive_client.DriveClientError, match="net use exit 2"):
        getattr(FailedCommand(), operation)(*(["W:"] if operation == "unmap" else []))


@pytest.mark.parametrize("error", [5, 1168])
def test_native_windows_credential_deletion_checks_result(monkeypatch, error):
    import ctypes
    from types import SimpleNamespace

    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: SimpleNamespace(CredDeleteW=lambda *args: 0),
                        raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    if error == 1168:
        drive_client.WindowsDrive().delete_credential("files.example.test")
    else:
        with pytest.raises(drive_client.DriveClientError, match="Windows error 5"):
            drive_client.WindowsDrive().delete_credential("files.example.test")
