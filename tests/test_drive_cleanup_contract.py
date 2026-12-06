"""The same synthetic cleanup failures must remain retryable in both Windows clients."""
import json
import shutil

import pytest
from test_drive_client import FakeWindows
from test_drive_windows import run_helper_probe

from wiki_hub import drive_client
from wiki_hub.cli import CredentialStore


@pytest.mark.parametrize("client", ["cli", "helper"])
@pytest.mark.parametrize("failure", ["mappings", "unmap", "credential", "revoke", "pending", "missing"])
def test_windows_clients_share_cleanup_failure_contract(tmp_path, client, failure):
    unc, inbox = r"\\files.example.test\wikis", r"\\files.example.test\inbox"
    if client == "helper":
        if not shutil.which("pwsh"):
            pytest.skip("PowerShell is required")
        result = run_helper_probe(tmp_path, "$global:Failure = '" + failure + "'\n" + r'''
$global:Calls = @()
$global:Mapped = @{ 'W:' = '\\files.example.test\wikis'; 'I:' = '\\files.example.test\inbox';
    'L:' = '\\other.example.test\documents' }
function Get-WikiDriveMappings {
    if ($global:Failure -eq 'mappings') { throw 'original-mappings' }
    return $global:Mapped
}
function Invoke-WikiDriveNet($Arguments) {
    $global:Calls += 'unmap:' + $Arguments[1]
    if ($global:Failure -eq 'unmap') { throw 'original-unmap' }
    $global:Mapped.Remove($Arguments[1])
    return @{ ExitCode = 0 }
}
function Remove-WikiDriveCredential($Target) {
    $global:Calls += 'credential'
    if ($global:Failure -eq 'credential') { throw 'original-credential' }
}
function Invoke-WikiDriveApi($Method, $Path, $Token, $Body) {
    $id = $Path.Split('/')[-2]
    $global:Calls += 'revoke:' + $id
    if ($global:Failure -eq 'revoke' -and $id -eq 'first') { throw 'original-revoke' }
    if ($global:Failure -eq 'missing') { return @{} }
    return @{ revoked = $true; pending = ($global:Failure -eq 'pending') }
}
Set-WikiDriveRecord @{ device = 'first'; unc = '\\files.example.test\wikis';
    inbox_unc = '\\files.example.test\inbox'; target = 'files.example.test';
    pending_revocations = @('second'); cleanup_only = $false }
$status = @{ devices = @(@{ id = 'first' }, @{ id = 'second' }) }
$errorText = ''
try { Disconnect-WikiDrive 'synthetic' $status 'RENAMED' } catch { $errorText = $_.Exception.Message }
@{ calls = @($global:Calls); error = $errorText; record = (Get-WikiDriveRecord);
    unrelated = $global:Mapped['L:'] } | ConvertTo-Json -Depth 5 -Compress | Write-Output
''')
        assert result.returncode == 0, result.stderr
        observed = json.loads(result.stdout.splitlines()[-1])
        calls, error, record = observed["calls"], observed["error"], observed["record"]
        unrelated = observed["unrelated"]
    else:
        calls = []

        class Windows(FakeWindows):
            def mappings(self):
                if failure == "mappings":
                    raise RuntimeError("original-mappings")
                return super().mappings()

            def unmap(self, letter):
                calls.append("unmap:" + letter)
                if failure == "unmap":
                    raise RuntimeError("original-unmap")
                super().unmap(letter)

            def delete_credential(self, target):
                calls.append("credential")
                if failure == "credential":
                    raise RuntimeError("original-credential")
                super().delete_credential(target)

        class Client:
            server = "https://wiki.example.test"

            def request(self, method, path):
                assert method == "POST" and path.endswith("/revoke")
                device = path.split("/")[-2]
                calls.append("revoke:" + device)
                if failure == "revoke" and device == "first":
                    raise RuntimeError("original-revoke")
                if failure == "missing":
                    return {}
                return {"revoked": True, "pending": failure == "pending"}

        store = CredentialStore(tmp_path / "cli")
        store.keyring = None
        drive_client._save_record(store, Client.server, {"device": "first", "unc": unc, "inbox_unc": inbox,
                                                       "pending_revocations": ["second"]})
        windows = Windows({"W:": unc, "I:": inbox, "L:": r"\\other.example.test\documents"})
        error = ""
        try:
            drive_client.disconnect(Client(), store, windows=windows, out=lambda _text: None)
        except Exception as exc:
            error = str(exc)
        record = drive_client._record(store, Client.server)
        unrelated = windows.mapped["L:"]
    assert calls.count("credential") == 1
    assert [call for call in calls if call.startswith("revoke:")] == ["revoke:first", "revoke:second"]
    if failure != "mappings":
        assert {call for call in calls if call.startswith("unmap:")} == {"unmap:W:", "unmap:I:"}
    assert unrelated == r"\\other.example.test\documents"
    assert record and record["cleanup_only"]
    if failure in {"mappings", "unmap", "credential", "revoke"}:
        assert error == "original-" + failure
    if failure in {"revoke", "pending", "missing"}:
        assert record["pending_revocations"]
